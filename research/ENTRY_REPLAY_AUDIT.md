# Scanner 3 — Entry replay artifact audit

Audit date: 2026-12-10  
Research branch only. No production code or Scanner 7.97 changes.

## Artifacts inspected

- Frozen 100-asset Kraken dataset: Actions artifact `16377447163`, source collection run `48494683193`.
- Spot lower-timeframe supplement: artifact `16384700876`.
- Entry-family replay: Actions run `48506915569`, output artifact `16384721212`.
- Replay commit: `579eb9e958487db3ae72dfc86628098a2d18e27b`.
- Current research branch at audit: `f426c07b1f5d2e3f8cee58067f08919589f7bbca`.
- Production `main` remains `9c9dcc1d316565c07d74d62b82665ecaf598eb52`.

## Data integrity and coverage

The original archive contains 100 unique assets, 95 Spot series and 51 Futures contracts (46 assets have both venue observations), and 591 coverage rows. All 591 compressed candle files were parsed. No duplicate or non-increasing timestamps, malformed OHLC geometry, non-positive OHLC prices, negative volume, or intervals larger than the expected interval were detected.

Actual original coverage:
- Futures: 180 days of 1h, 4h and 1d; 30 days of 15m; 14 days of 5m; 3 days of 1m.
- Spot: 95 assets with 1h/4h/1d, limited by Kraken REST to at most 720 candles per interval; five sample assets have no Spot series.
- Futures lower-timeframe zero-volume bars are common. The prior activity audit found median zero-volume shares of 71.5% on 1m, 28.5% on 5m and 6.6% on 15m. These are inactive/no-trade observations, not proof of executable liquidity.

The Spot supplement successfully collected 190 series (95 assets × 5m/15m), 721 rows each, with no collection errors. Its 190 files also passed timestamp ordering, OHLC and non-negative-volume checks.

**Critical coverage qualification:** these Spot series contain only the latest 720 candles: about 2.5 days at 5m and 7.5 days at 15m. They do not overlap most of the 180-day 1h/4h event history. Consequently the replay output reports zero Spot entry-family trades. This is a history-overlap limitation, not evidence that Spot has no signals. The replay's static limitation text saying Spot lower-timeframe candles are absent is stale; the supplement was merged (781 total coverage rows), but the historical overlap remains insufficient.

## Replay design

- Trend-start candidates are exact Scanner LazyBear Impulse MACD transition markers.
- Outcomes are labels only: first touch of ±3 ATR within 48 closed 1h candles, or ±4 ATR within 42 closed 4h candles. Same-bar double touch and no-touch are neutral.
- Entry variants use the exact Scanner SQZMOM histogram/color implementation.
- Entries are next 5m open after the trigger; stop distances 1.0/1.5/2.0 ATR; target 1.5R; maximum hold 24h; same-bar stop/target is resolved conservatively.
- Costs are sensitivity assumptions of 5/10/20 bps round trip, not the user's exact Kraken fee tier.
- Liquidity summaries use causal rolling active-bar shares (5m last hour >=50%, 15m last two hours >=70%). This is a research screen, not an accepted production gate.
- The asset/time holdout in this artifact is diagnostic only. The candidate methods were selected after inspecting the same sample; it is not an untouched final test.

## Verified first results

Mature cross catalogue: 7,076 1h and 3,214 4h events across Spot and Futures. These are indicator transition observations with barrier outcomes, not 10,290 independent clean trends.

### 1h entries — Futures liquid subset

At 10 bps round-trip sensitivity, none of the tested families had positive mean net R:
- Immediate after 1h cross: 253 trades; net mean -0.414R (1 ATR), -0.336R (1.5 ATR), -0.342R (2 ATR).
- First 5m SQZMOM: 254 trades; -0.518R, -0.338R, -0.242R.
- 5m SQZMOM + 15m Impulse alignment: 235 trades; -0.475R, -0.310R, -0.216R.
- 5m SQZMOM + 15m color confirmation was worse; mandatory SMC fresh-break/retest variants were also not positive at 10 bps.

**Decision:** do not accept the current 1h cross as a tradable entry by itself. Keep investigating pre-cross impulse, better risk placement and pullback structure; do not add more hard filters merely to reduce trade count.

### 4h entries — Futures liquid subset

The strongest exploratory family is 4h Impulse transition + first 5m SQZMOM trigger while 15m Impulse direction agrees:
- 63 trades in the liquid subset.
- With a 1 ATR stop: 55.6% wins, +0.389R gross mean, -0.014R net mean at 10 bps.
- Asset daily-aligned subset: 20 trades, 15 wins (75%), +0.875R gross and +0.435R net mean at 10 bps.
- At 1.5 ATR stop the daily-aligned subset is +0.332R net at 10 bps; at 2 ATR it is +0.155R.
- Adding BTC daily alignment leaves 19 observations and is slightly weaker than asset-daily alignment alone.

This is a candidate for more testing, not an accepted rule. The 20-event daily-aligned subset is small. Its internal asset/time holdout has only 19 total test trades across five folds and mixed fold results; the diagnostic cannot establish robust positive expectancy.

First EMA20 pullback/reclaim followed by SQZMOM was materially weaker. Making a fresh SMC OB break or retest mandatory was also weaker/later in this sample. SMC should remain optional confluence/stop-location context unless a larger independent sample proves otherwise.

## Problems to fix before trusting or extending this replay

1. **Spot historical overlap:** the 720-candle Spot supplement is too short to evaluate most historical 1h/4h crosses. Obtain Kraken's official historical OHLCVT archive or explicitly limit Spot analysis to its actual overlapping recent window. Never label the current zero-trade Spot result as a strategy failure.
2. **Collector lookback reporting:** the collector requests longer lower-timeframe ranges than the returned data actually contains. Coverage must be based on received timestamps and API caps, not requested days.
3. **Stale output metadata:** update the replay limitation text and report to state that Spot 5m/15m supplement was merged but does not overlap most historical cross events.
4. **Fold construction:** keep all observations for an asset/time cluster together, purge overlapping forward-label horizons at split boundaries, and add an untouched chronological final test after the candidate is frozen.
5. **Entry independence:** cluster repeated and overlapping cross events by asset/venue/direction/time before confidence intervals and aggregate trade statistics. Report BUY and SELL separately.
6. **Costs/execution:** validate the 5/10/20 bps sensitivity against actual venue fee tier, spread and realistic slippage. Current figures are not a live fill guarantee.
7. **Trend quality:** ATR barrier labels are objective research outcomes, not yet human/structural trend labels. Add persistence, structure, pullback quality and trend-failure labels before final Scanner 3 decisions.

## Current decision

No 1h or 4h entry family is approved for production. The 4h + SQZMOM + 15m Impulse + asset-daily-alignment combination is the leading research candidate, but it is small-sample and not yet independently validated. Continue research on this branch only. Do not merge PR #3 or change `main` until the data-overlap, holdout and cost issues are resolved.
