# Scanner 4 — implementation contract

Scanner 4 is being built independently on the `scanner4-build` branch of
`javidiiran/scanner-3`. The current `main` branch and its running Scanner 3
workflow remain untouched until Scanner 4 is complete, validated, and ready
for a controlled replacement.

## Reused product behavior (not reused engine code)

The final Scanner 4 entry point and runner must reproduce Scanner 3's Telegram
panel, button order and button behavior, manual/automatic report separation,
state/history handling, Tehran-time daily reset, and report delivery behavior.
These parts will be reimplemented cleanly for Scanner 4; Scanner 3's signal
engine will not be imported or called.

## Market baskets

1. Build the 20-member Kraken Futures basket first, ranked by the combined
   daily ADX + daily ER criterion.
2. Build the 20-member Kraken Spot basket second, using its own daily ADX + ER
   ranking, skipping every symbol already selected for Futures and continuing
   down the Spot ranking until 20 unique Spot symbols are selected.
3. The scanner universe is exactly those 40 unique symbols. Basket membership
   is user-removable; removals must be respected by the scan loop and refreshed
   on the next basket rebuild.
4. Exact ADX/ER calculation, tie-break, refresh cadence, and deletion UX are
   pending the user's remaining specifications.

## Direction label

- Display weekly, daily, and hourly percentage changes alongside each symbol.
- The allowed signal direction is determined by the colors of the latest
  three CLOSED daily candles: at least two green candles => BUY; at least two
  red candles => SELL. If neither side has a majority (e.g. doji combination),
  there is no allowed direction.
- No signal may be emitted against the allowed direction.
- The weekly change value is a display metric; it does not override this
  explicit three-daily-candle direction rule.

## Signal state machine

All slope and candle tests use CLOSED candles. No minimum slope magnitude is
imposed: any non-zero slope reversal toward the allowed direction is eligible.

1. **4h trigger**
   - Read the main line (MD) of Impulse MACD on 4h; no MACD/Signal crossover.
   - Any fresh change from a non-aligned slope (down/flat for BUY, up/flat for
     SELL) to a slope toward the allowed direction starts stage 1.
2. **1h confirmation (within the four-hour stage-1 window)**
   - The first subsequent closed 1h candle whose MD slope changes toward the
     allowed direction confirms the hourly gate.
3. **15m + 5m + SMC gate (same evaluation)**
   - Latest closed 15m and 5m MD slopes must both point in the allowed
     direction at the same scan evaluation.
   - A direction-aligned LuxAlgo SMC Order Block must be confirmed after the
     1h turn. The latest closed 15m price candle itself must close through that
     box in the signal direction. Any later re-entry invalidates the breakout.
   - The LuxAlgo OB builder is ported from Scanner 3 / Scanner 10.3, retaining
     internal length 5, swing length 50, ATR length 200, ATR volatility
     parsing, close-based structure breaks, and high/low mitigation.
4. **Stage 2 (unlimited wait)**
   - After the 1h + 15m + 5m + SMC gate passes, wait without a time limit for
     the first new 1m MD slope change toward the same direction.
   - That 1m event emits the signal. Earlier filters are not rechecked after
     stage 2 begins.
5. Stage 1 expires four hours after the 4h trigger. A change in the allowed
   daily direction invalidates an opposite candidate. A consumed 4h candle
   cannot arm another candidate.

## Current implementation status

- `scanner4_engine.py` contains the exact Scanner 3 LazyBear Impulse MACD MD
  calculation, three-candle direction label, the two-stage candidate state
  machine, Scanner 3 LuxAlgo SMC OB port for 15m, and self-tests.
- Exchange data adapters, daily ADX/ER ranking and unique basket assembly,
  Telegram panel/report implementation, persistent state integration,
  basket deletion controls, and workflow replacement are not yet implemented.
- Do not activate Scanner 4 or delete/disable Scanner 3 workflows until the
  remaining requirements are supplied and the new implementation passes
  validation.
