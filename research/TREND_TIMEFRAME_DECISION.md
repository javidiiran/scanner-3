# Scanner 3 — trend timeframe decision

Date: 2026-12-10  
Scope: research branch only. This decision does not authorize a production change or a merge to `main`.

## Decision

Use **4h as the primary trend-structure and trend-regime timeframe**, with 1h as the early-development / setup timeframe and 5m/15m as entry-timing timeframes. Daily is context, not a mandatory same-direction gate.

This is a research architecture decision, not a claim that the 4h strategy is already proven profitable.

## Why 4h leads

The first 100-asset replay found that the tested 1h cross-based entry families were negative on the liquid Futures subset after the modeled 10 bps round-trip cost. The 4h path was more promising, especially when 4h direction was supported by the asset's daily regime, but the daily-aligned sample was only 20 trades and the diagnostic holdout was too small and mixed to establish robust expectancy.

Therefore:
- Do not use a 1h LazyBear cross alone as the definition of a tradable trend start or as an entry.
- Prioritize 4h structure in the next research iteration.
- Keep the 1h path in the study as an early-warning / setup layer; do not discard it.
- Do not hard-gate every 4h start on daily direction: that risks excluding early reversals and new trends.

## Timeframe responsibilities

| Timeframe | Responsibility | Research treatment |
|---|---|---|
| 1d | Broad market/asset context, relative strength and major regime | Soft context and stratification; not a universal hard gate |
| 4h | Main trend structure: compression-to-expansion, directional impulse, swing/structure break, trend regime | Primary trend-start candidate and main directional framework |
| 1h | Early development, confirmation, first pullback, continuation and re-entry opportunities | Setup and timing layer; test both before and after the 4h confirmation |
| 15m | Local momentum/structure confirmation | Entry confirmation; compare Impulse MACD and SQZMOM states |
| 5m | Precise trigger and execution simulation | Entry trigger only after higher-timeframe context; use next-bar fills |
| 1m | Optional execution refinement | Not a required trend filter; evaluate only if data quality and realistic costs justify it |

## Important anti-lateness rule

A closed 4h candle is reliable but can confirm a move late. The scanner research must therefore compare two causal paths:

1. **Early candidate path:** detect a possible 4h trend beginning from observable 1h/15m evidence while the 4h candle is still forming, without using its eventual close or future data. The candidate must be marked provisional in research and evaluated only with information available at that timestamp.
2. **Confirmed path:** wait for the 4h candle to close and confirm the structural/momentum change.

Measure the trade-off explicitly: lead time gained, false-start rate, missed starts, entry price deterioration, MFE/MAE, and net expectancy after fees/slippage. Never use an unfinished 4h candle's final OHLC values retrospectively.

## Candidate feature families to test

Do not lock the design to one indicator. Compare and ablate:
- 4h swing structure / range breakout and reclaim, including prior high/low and Donchian-style levels.
- Volatility compression followed by expansion (ATR and range percentiles).
- Relative volume and volume impulse, plus participation-quality measures that account for zero-volume bars.
- LazyBear Impulse MACD state and histogram slope/acceleration.
- SQZMOM histogram state, color transitions and slope on 1h/15m/5m.
- ADX/DMI and Efficiency Ratio as descriptive strength/quality variables, not automatically hard gates.
- Relative strength versus BTC and asset daily regime.
- SMC order blocks / liquidity sweeps as optional confluence and stop-location context, not mandatory blockers.

## Entry families to compare

For each 4h candidate, replay:
- earliest causal 1h/15m setup before the 4h close;
- first 1h pullback after 4h confirmation;
- first 15m SQZMOM momentum re-acceleration;
- 5m SQZMOM trigger with 15m direction agreement;
- structure-break/retest and EMA20 reclaim variants.

Use next available executable bar, realistic venue-specific fees/spread/slippage, conservative same-bar stop/target handling, and no look-ahead. Report Spot and Futures separately, BUY and SELL separately, and BTC-aligned/opposed separately. Deduplicate overlapping signals into trend episodes for statistical confidence.

## Promotion criteria

No production signal logic is changed until:
- lower-timeframe data genuinely overlaps the 4h/1h events being evaluated;
- unavailable history is reported as unavailable, never as zero signals;
- results are stable across assets and time periods, including an untouched out-of-sample period;
- sample size and confidence intervals are adequate;
- expectancy remains positive after realistic costs and is not driven by a few assets or episodes;
- live shadow monitoring confirms causal timing and operational reliability.

Until then, 4h is the **primary research anchor**, not a production gate. Keep `main` unchanged.
