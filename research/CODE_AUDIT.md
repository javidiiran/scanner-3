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
- The shared core's `higher_context` argument is not populated by the active `_engine_one()` call. There is no 4h/1d direction input in the active live signal decision path.
- The code has no independent 4h trend-start discovery path yet.

### Reporting
- Signals carry market type, daily ADX+ER rank within their market, 1d ADX/ER, hourly phase, and entry details.
- Signal reporting requests Technical Ratings and Impulse MACD for 5m, 15m, 30m, 1h, 4h, and 1d.
- Hourly phase is computed for all symbols, but the normal report renders it for signals and BTC/XAUT; it does not print a complete all-symbol market-status table/list. If the requirement is to show market status for every scanned asset, this is still incomplete.
- README is stale and still describes the old basket architecture and Futures-only scanning.

## Backtest audit — not adequate for the requested 50-asset study

The current `backtest_scanner3.py` is a six-symbol Kraken Futures replay, not the requested 50-asset Spot + Futures event study:
- Fixed targets are WLFI, STRK, ENA, LDO, WIF, and ZRO (with WLFI/WLF aliases).
- Timeframe map includes 1m, 5m, 15m, 1h, and 1d; it does not include 4h.
- No reproducible 50-asset random/stratified sample, frozen market-cap snapshot, or asset/venue manifest exists.
- It does not compare the requested early pre-cross, first pullback, 4h start, and between-cross second-wave entry families as independent experiments.
- Execution assumes next 5m open, 1 ATR stop, 1.5 ATR target, and a 24h horizon. Fees, spread, and slippage are explicitly omitted.
- MFE/MAE are calculated across the full 24h future window even if the simulated trade exits earlier. Those values therefore are not trade-lifetime MFE/MAE and must not be interpreted as such.
- Same-bar stop/target collision is conservatively counted as a stop.
- The existing workflow is configured for a 30-day fixed-symbol replay; it does not run the 50-asset study.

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
