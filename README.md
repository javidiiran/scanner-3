# Scanner 3

Scanner 3 is a no-order-execution market scanner for Kraken Spot and Futures.

## Current live implementation (code audit)

- Discovers eligible Kraken Spot USD/USDT/USDC pairs and active Kraken Futures instruments.
- Scans the union of the returned Spot and Futures instruments; basket membership is not used as a live eligibility gate.
- Calculates daily ADX + Efficiency Ratio and ranks underlying assets separately within Spot and Futures.
- Calculates hourly market phase for every symbol in the scan cycle.
- Uses one shared signal core with two setup types: 1h trend-start and mid-trend continuation/re-entry.
- The 1h trend-start setup currently requires a recent 1h Impulse MACD cross and a subsequently confirmed, direction-aligned 15m SMC Order Block breakout.
- Continuation currently uses 1h direction, 15m SMC retest context, and a 5m sweep/reclaim + momentum trigger.
- Signal reports include market type, daily ADX+ER rank, six-timeframe Technical Ratings and Impulse MACD status, and 1h market phase.
- No order execution.

## Important limitations — research not yet complete

- The active signal decision path does not yet include a separate 4h trend-start engine or populated 4h/1d higher-timeframe context.
- The current final 1m confirmation is a hard gate and has not yet been validated against early-entry alternatives.
- The current backtest is a fixed six-symbol Kraken Futures replay, not a 50-asset Spot + Futures study. It does not include 4h.
- The current normal report does not yet print a complete market-status list for every scanned symbol.
- The historical replay omits fees, spread, and slippage; its MFE/MAE calculation needs correction for actual trade lifetime.

See [research/CODE_AUDIT.md](research/CODE_AUDIT.md) for the read-only code audit and [research/START_TREND_STUDY.md](research/START_TREND_STUDY.md) for the empirical study protocol.

Research findings are not production rules until the 50-asset dataset, event study, ablations, and out-of-sample validation have been completed. The production `main` branch has not been changed by this research work.
