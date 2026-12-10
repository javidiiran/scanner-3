# Scanner 3 — Current Code Audit (research branch)

Audit ref: `research/50-asset-start-study`
Scope: read-only inspection of `scanner.py`, `scanner3_engine.py`, `backtest_scanner3.py`, README, and the existing backtest workflow.
Production branch: `main` was not modified.

## Corrections to the first inspection note

The first note incorrectly implied Spot support was absent. The code does contain Kraken Spot discovery and candle retrieval:
- `get_spot_instruments()` reads Kraken AssetPairs.
- `get_spot_tickers()` obtains spot ticker snapshots.
- `fetch_candles()` routes `SPOT:` symbols through Kraken public OHLC.
- `run_scanner3()` unions active Futures and Spot symbols and submits every returned symbol to the shared scan.

Therefore, the live full-market Spot + Futures path exists in code. The actual concern is not absence of Spot discovery; it is incomplete coverage, stale documentation, and gaps between the current signal engine and the requested 1h/4h/1d research design.

## Verified current implementation

### Market universe and ranking
- Live universe is the union of active Kraken Futures instruments and eligible Kraken Spot USD/USDT/USDC pairs.
- Legacy basket state keys are explicitly removed; the current live scan does not use basket membership as a symbol gate.
- Daily ADX + ER metrics are calculated per instrument and ranked separately for Spot and Futures.
- Rank grouping de-duplicates underlying assets inside each market using `asset_key`; each instrument for the same asset inherits that asset's market rank.
- Hourly market-phase analysis is calculated for every symbol in the cycle.
- Spot OHLC uses Kraken's public OHLC endpoint, whose response is capped at 720 candles. Missing history must be recorded rather than treated as valid full history.

### Signal engine
- The active live loop calls `_engine_one()` for each symbol. It does not call an independent 4h trend-start engine.
- The shared core has two setup labels: `trend_start` and `mid_trend_continuation`. These are two setup paths within one core, not two independent full-timeframe discovery engines.
- The trend-start path requires a fresh 1h Impulse MACD cross no older than four 1h bars, then a same-direction 15m SMC Order Block confirmed after the hourly cross and broken by a 15m close.
- The current start path rejects an OB created before the hourly cross. This is an assumption to test, not a proven rule.
- After the OB breakout, any later wick back into the OB invalidates the setup. This is stricter than distinguishing wick penetration from close-through/structural invalidation; it must be tested.
- Continuation requires an active 1h Impulse MACD direction, rejects range/exhaustion phases, requires an aligned 15m OB retest, and requires a 5m liquidity sweep/reclaim, same-direction 5m Impulse turn, and directional candle close. SQZMOM is a bonus, not a hard gate.
- For new starts, 15m and 5m entry scores are combined; the current minimum is 55, not the 70 stated in the `scanner.py` module header.
- Both setup paths are subject to a final 1m Impulse MACD direction/freshness confirmation. This may delay or miss early moves and must be ablated.
- The shared core now receives closed 4h and daily context from each symbol bundle. The signal gate requires at least one of those two timeframes to have a direction matching the candidate; it does not require both to agree, so a daily-aligned early reversal can still pass while 4h EMA slope is temporarily opposed.
- The 1m Impulse direction is now informational rather than blocking: signals are issued on the closed 5m bar and evaluated at the next 5m open; 1m aligned/opposed/unavailable status is retained in the report.
- The code still has no independent 4h structural trend-start discovery path. The three 4h structural families remain research candidates until lower-timeframe entry tests and a forward shadow period pass.
- The daily direction/ADX/ER context is carried from the hourly cached daily-rank pass; the 4h context is fetched in the per-symbol bundle. This avoids repeating the daily OHLC request for every scan cycle. The exact engine replay now includes 4h candles so the context gate is tested causally.

### Reporting
- Signals carry market type, daily ADX+ER rank within their market, 1d ADX/ER, hourly phase, and entry details.
- Signal reporting requests Technical Ratings and Impulse MACD for 5m, 15m, 30m, 1h, 4h, and 1d.
- Hourly phase is computed for all symbols, but the normal report renders it for signals and BTC/XAUT; it does not print a complete all-symbol market-status table/list. If the requirement is to show market status for every scanned asset, this is still incomplete.
- README is stale and still describes the old basket architecture and Futures-only scanning.

## Backtest audit — legacy replay versus the new 100-asset research pipeline

The legacy `backtest_scanner3.py` remains a six-symbol Kraken Futures replay. Its timeframe map now includes 4h, and it is used as the execution harness for the exact-engine research replay; by itself it is still not the full-universe study:
- Its legacy target map remains WLFI, STRK, ENA, LDO, WIF, and ZRO (with WLFI/WLF aliases). Its chart fetcher now also respects the Kraken ~2,000-candle response ceiling by requesting 1,900 bars per window.
- The separate frozen research pipeline now covers 100 assets, 95 Spot pair mappings, and 51 Futures contracts, with 1h/4h/1d trend discovery and separate 5m/15m entry-family experiments.
- `research/replay_100_engine.py` runs the exact unified engine over all Futures contracts in the frozen sample. It uses next-5m-open fills, conservative same-bar stop handling, trade-lifetime MFE/MAE, and 5/10/20 bps cost sensitivity.
- `research/structural_trend_start_study.py` compares 4h and 1h structural/momentum start families; `research/structural_entry_timing_replay.py` tests causal lower-timeframe entries after 4h starts.
- Spot lower-timeframe execution remains incomplete until the official OHLCVT archive is selectively ingested; the current REST supplement covers only recent 5m/15m history.
- The legacy six-symbol backtest still omits fees/slippage and calculates MFE/MAE over the full 24h future window; do not use those legacy metrics as trade-lifetime measures.
- Same-bar stop/target collision remains conservatively counted as a stop.
- The legacy backtest workflow is still a fixed-symbol replay; the separate research workflows own the frozen 100-asset experiments.

## Research decisions from this audit

1. Do not tune production thresholds from the current six-symbol backtest.
2. Keep the current live code as a baseline only; do not promote its 1h-cross/OB/1m-gate assumptions as validated.
3. Build a separate research data pipeline with a frozen 50-asset sample, Spot/Futures venue mapping, 1h/4h/1d context, and lower-timeframe coverage explicitly reported.
4. Rebuild the replay around causal event labels and separate entry-family comparisons. Calculate MFE/MAE only until the actual simulated exit; also report event-level MFE/MAE independently.
5. Add fees, spread, and slippage assumptions, plus time/asset holdouts and confidence intervals.
6. Only after the research is run and artifacts inspected should an evidence-based rulebook and proposed production changes be prepared.

## Current completion status

- [x] Research protocol created.
- [x] Read-only code audit completed on the research branch.
- [ ] Frozen 50-asset sample manifest created.
- [ ] Historical Spot/Futures data collected and coverage validated.
- [ ] 1h/4h/1d event catalogue reconstructed.
- [ ] Entry-family ablation and out-of-sample evaluation run.
- [ ] Final evidence-based rulebook completed.
- [ ] Production changes proposed and independently validated.

No production signal code was changed by this audit.


## Observed latest main-branch backtest run (10 Dec 2026)

Inspected GitHub Actions run [48490912879](https://github.com/javidiiran/scanner-3/actions/runs/48490912879), commit `9c9dcc1d316565c07d74d62b82665ecaf598eb52`. The workflow completed successfully and its compile/self-test steps passed. That only proves the current six-symbol script ran; it does not validate the requested study.

Observed data counts printed by the run for each of the six Futures symbols were approximately:
- 1m: 20,142 candles
- 5m: 4,428 candles
- 15m: 1,999 candles
- 1h: 1,243 candles
- 1d: 95 candles

The requested evaluation window was 30 days, but the available 1m/5m/15m data counts are substantially below a full 30-day series. Since the live candidate requires 1m confirmation and the replay requires lower-timeframe candles, the effective evaluated period is not a fully covered 30-day sample. The report must use per-timeframe first/last timestamps and effective evaluation coverage, not just the requested `--days 30` value.

Observed signal outcomes:
- Unified combined engine: 6 signals, 6 resolved, 1 win, 5 losses, 16.67% win rate, average realized result -0.5833R.
- The report's `engine_1` and `engine_2` buckets both show zero signals because the current candidate engine label is `ENGINE_ALL_MARKETS`, while the stats code still filters for the old labels `ENGINE_1_GENERAL` and `ENGINE_2_TREND_HUNTER`. Those two subtotals are therefore invalid/misleading; only the combined count is meaningful in this run.
- Independent SMC-only breakout events: 221, 95 wins, 126 losses, 42.99% win rate, average +0.0747R before costs. This is a weak gross edge, not proof of a tradable strategy; fees/spread/slippage could erase it, and event clustering reduces the effective independent sample size.
- SMC active-OB confluence did not improve the aggregate six-signal result: all six engine signals already had an active OB direction match. Only one signal matched a fresh OB breakout in the preceding three 15m bars, and that one trade won; one observation is not enough to accept the condition.
- OB retest-hold group had zero observations in the six signal sample.

### My interpretation

The current replay does not justify keeping the current rules as proven, nor replacing them with a new hard rule. The most useful finding is diagnostic: the current signal engine produced very few trades and most were stopped, while its 24h MFE/MAE values are distorted by measuring beyond the simulated exit. The separate SMC breakout sample has only a small gross average return despite a 42.99% win rate. This points to testing entry timing, stop placement/volatility normalization, and post-breakout retest behavior separately—not simply tightening more filters.

The next valid experiment must first fix data coverage and label consistency, then compare (a) pre-cross early impulse, (b) cross + OB breakout, (c) first OB/structure pullback, (d) 15m MACD-line turn between hourly crosses, and (e) 4h start with 1d context. Report event capture and trade P&L separately. Do not select rules from the six-signal outcome.

